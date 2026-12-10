from __future__ import annotations

import asyncio
import functools
import gc
import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from faster_whisper import WhisperModel

import numpy as np

from portal.transcription.providers.base import BoothTranscriptionState, ProviderConfig, TranscriptionProvider

logger = logging.getLogger(__name__)

#: 16 kHz, 16-bit mono PCM.
BYTES_PER_SECOND = 32000
#: Audio from the end of one chunk heard again at the start of the next.
OVERLAP_BYTES = BYTES_PER_SECOND


@dataclass
class ModelEntry:
    model: WhisperModel
    last_used: float


_loaded_models = {}
_active_booths_per_model = {}
_model_lock = threading.Lock()
_load_lock = threading.Lock()


def increment_model_ref(model_size: str):
    with _model_lock:
        _active_booths_per_model[model_size] = _active_booths_per_model.get(model_size, 0) + 1


def decrement_model_ref(model_size: str):
    with _model_lock:
        if model_size in _active_booths_per_model:
            _active_booths_per_model[model_size] = max(0, _active_booths_per_model[model_size] - 1)


def is_model_loaded(model_size: str) -> bool:
    """Whether ``model_size`` is in memory now (idle models are evicted after an hour)."""
    with _model_lock:
        return model_size in _loaded_models


def get_model(model_size: str):
    with _model_lock:
        if model_size in _loaded_models:
            _loaded_models[model_size].last_used = time.time()
            return _loaded_models[model_size].model

    with _load_lock:
        # Double-check inside the load lock
        with _model_lock:
            if model_size in _loaded_models:
                _loaded_models[model_size].last_used = time.time()
                return _loaded_models[model_size].model

        logger.info(f"Loading faster-whisper model: {model_size}")
        from faster_whisper import WhisperModel

        model = WhisperModel(model_size, device="cpu", compute_type="int8")
        with _model_lock:
            _loaded_models[model_size] = ModelEntry(model=model, last_used=time.time())
            return _loaded_models[model_size].model


async def eviction_loop():
    while True:
        await asyncio.sleep(60 * 15)  # Check every 15 minutes
        now = time.time()
        to_delete = []
        with _model_lock:
            for size, entry in _loaded_models.items():
                refs = _active_booths_per_model.get(size, 0)
                if refs == 0 and (now - entry.last_used) > 3600:
                    to_delete.append(size)
            for size in to_delete:
                logger.info(f"Evicting idle model: {size}")
                del _loaded_models[size]
        if to_delete:
            gc.collect()


_eviction_task = None


def start_eviction_loop():
    global _eviction_task
    if _eviction_task is None:
        try:
            loop = asyncio.get_running_loop()
            _eviction_task = loop.create_task(eviction_loop())
        except RuntimeError:
            pass


@functools.lru_cache(maxsize=64)
def _hotwords(model_size: str, terms: tuple[str, ...]) -> str:
    """The terms joined for ``hotwords``, keeping whole terms from the front that fit in the
    ``max_length // 2 - 1`` tokens faster-whisper keeps (``WhisperModel.get_prompt`` cuts the rest
    mid-term). Non-Latin scripts take many more tokens per character (#1164). Cached per model and terms.
    """
    model = get_model(model_size)
    limit = model.max_length // 2 - 1
    kept = list(terms)
    while kept and len(model.hf_tokenizer.encode(" " + ", ".join(kept), add_special_tokens=False).ids) > limit:
        kept.pop()
    if len(kept) < len(terms):
        logger.warning(
            "Glossary too long for Whisper's prompt (%d tokens): using the first %d of %d terms",
            limit,
            len(kept),
            len(terms),
        )
    return ", ".join(kept)


COMPRESSION_RATIO_THRESHOLD = 2.4
LOG_PROB_THRESHOLD = -1.0
NO_SPEECH_THRESHOLD = 0.6


def _needs_fallback(segment) -> bool:
    """Whether faster-whisper would retry this segment at a higher temperature: its text repeats
    itself (a loop) or has low confidence, unless it is silence (``generate_with_fallback``)."""
    low_confidence = segment.avg_logprob < LOG_PROB_THRESHOLD
    if low_confidence and segment.no_speech_prob > NO_SPEECH_THRESHOLD:
        return False
    return low_confidence or segment.compression_ratio > COMPRESSION_RATIO_THRESHOLD


#: Text this unlikely to be speech, made only of prompt words, is Whisper repeating its prompt.
PROMPT_ECHO_NO_SPEECH_PROB = 0.3


def _is_prompt_echo(text: str, no_speech_prob: float, prompt: str) -> bool:
    """Whether text from one segment only repeats Whisper's prompt, on silence or noise.

    Echoes of the prompt read as confident text, so ``no_speech_prob`` tells them from spoken
    terms: usually under 0.1 for speech and 0.4 or more for an echo. Very quiet, noisy speech
    can cross the threshold and is then dropped too.
    """
    if no_speech_prob < PROMPT_ECHO_NO_SPEECH_PROB:
        return False
    words = re.findall(r"\w+", text.casefold())
    prompt_words = frozenset(re.findall(r"\w+", prompt.casefold()))
    return bool(words) and all(word in prompt_words for word in words)


class LocalProvider(TranscriptionProvider):
    async def process_chunk(
        self,
        chunk: bytes,
        language_code: str,
        model_variant: str,
        config: ProviderConfig,
        booth_state: BoothTranscriptionState | None = None,
        *,
        prompt: str | None = None,
    ) -> str:
        """Transcribe one chunk. ``prompt`` is text Whisper reads as preceding speech, e.g.
        glossary terms so it spells them as written; None (the default) gives no prompt."""
        if booth_state:
            # Prepend the overlap (up to the last 1.0 s heard) to the current chunk, so a word cut
            # at the previous chunk's end is heard whole; words inside it are dropped below.
            overlap_seconds = len(booth_state.overlap_buffer) / BYTES_PER_SECOND
            overlap_audio = booth_state.overlap_buffer + chunk
            # Keep the last 1.0 s of everything heard, not only of this chunk: a chunk shorter
            # than a second must not shorten the next overlap.
            booth_state.overlap_buffer = overlap_audio[-OVERLAP_BYTES:]
        else:
            overlap_seconds = 0.0
            overlap_audio = chunk

        audio_data = np.frombuffer(overlap_audio, np.int16).astype(np.float32) / 32768.0
        if prompt is None:
            prompt = config.prompt
        return await asyncio.to_thread(
            self._run_inference,
            audio_data,
            language_code,
            model_variant,
            booth_state,
            prompt,
            overlap_seconds,
            terms=config.terms,
        )

    def _run_inference(
        self,
        audio_data: np.ndarray,
        language_code: str,
        model_size: str,
        booth_state: BoothTranscriptionState | None,
        prompt: str | None = None,
        overlap_seconds: float = 1.0,
        terms: tuple[str, ...] = (),
    ) -> str:
        model = get_model(model_size)
        options = {
            "beam_size": 5,
            "vad_filter": True,
            "language": language_code if language_code else None,
            "word_timestamps": True,
            "compression_ratio_threshold": COMPRESSION_RATIO_THRESHOLD,
            "no_speech_threshold": NO_SPEECH_THRESHOLD,
            "log_prob_threshold": LOG_PROB_THRESHOLD,
            "condition_on_previous_text": False,
            "initial_prompt": prompt,
        }
        segments = None
        hotwords = _hotwords(model_size, tuple(terms)) if terms else ""
        if hotwords:
            # Biases decoding towards the event glossary's spellings (#1164). Whisper can loop on the
            # hotwords instead (a long non-Latin glossary repeats "流媒体服务器1, ..."), and its
            # temperature fallback then retries the loop up to five more times, stalling the chunk
            # for 20 s or more. So the glossary gets one pass at temperature 0, and a chunk Whisper
            # rejects is transcribed again without it, as if the glossary were off.
            segments = list(model.transcribe(audio_data, hotwords=hotwords, temperature=0.0, **options)[0])
            if any(_needs_fallback(segment) for segment in segments):
                logger.info("Whisper rejected the chunk with the glossary terms; transcribing it without them")
                segments = None
        if segments is None:
            # Without terms the call is unchanged.
            segments, _ = model.transcribe(audio_data, **options)

        valid_words = []
        for segment in segments:
            if not getattr(segment, "words", None):
                # Fallback if words aren't available
                new_words = [segment.text]
            else:
                # Skip words inside the overlap, already captioned from the previous chunk. Its real
                # length is used: none for the first chunk, less than 1.0 s after a short one.
                new_words = [word.word for word in segment.words if word.end > overlap_seconds]
            # Judged on what is left after the overlap: an earlier word must not hide an echo.
            if prompt and _is_prompt_echo("".join(new_words), segment.no_speech_prob, prompt):
                continue
            valid_words.extend(new_words)

        return "".join(valid_words).strip()
