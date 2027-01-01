from __future__ import annotations

import asyncio
import functools
import gc
import logging
import re
import threading
import time
import unicodedata
import uuid
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from faster_whisper import WhisperModel

import numpy as np

from portal.transcription.aggregator import CaptionAggregator
from portal.transcription.providers.base import BoothTranscriptionState, ProviderConfig, TranscriptionProvider

logger = logging.getLogger(__name__)

#: 16 kHz, 16-bit mono PCM.
BYTES_PER_SECOND = 32000
#: Audio from the end of one chunk heard again at the start of the next.
OVERLAP_BYTES = BYTES_PER_SECOND

#: Silero VAD v6 operates on 512-sample (32 ms) frames at 16 kHz with a 64-sample context prefix.
VAD_FRAME_SAMPLES = 512
VAD_FRAME_BYTES = VAD_FRAME_SAMPLES * 2
VAD_CONTEXT_SAMPLES = 64
VAD_FRAME_DURATION_S = VAD_FRAME_SAMPLES / 16000.0
#: Speech probability hysteresis thresholds (matching faster-whisper VadOptions defaults).
VAD_SPEECH_THRESHOLD = 0.50
VAD_NEG_THRESHOLD = 0.35
#: Pre-speech ring buffer (~256 ms) so initial consonants are not clipped at speech onset.
PRE_SPEECH_PAD_FRAMES = 8
#: Consecutive frames above speech threshold required to confirm onset (64 ms; rejects clicks).
MIN_SPEECH_START_FRAMES = 2
#: Minimum active speech frames (~160 ms) required to dispatch a pause-ended segment;
#: retains short commands (e.g. 224 ms / 7 frames) while still rejecting brief 32-128 ms clicks.
MIN_SPEECH_FRAMES = 5
#: Trailing silence frames (~416 ms) that signal a natural end-of-phrase pause.
SILENCE_END_FRAMES = 13
#: Prefer a 192 ms gap after 3.07 s of speech. Force a guarded cut at 4.10 s.
MICRO_PAUSE_FRAMES = 6
SOFT_MAX_SPEECH_FRAMES = 96
HARD_MAX_SPEECH_FRAMES = 128
#: First live interim preview (~1.02 s after speech onset) for low first-word latency.
INTERIM_FIRST_FRAMES = 32
#: Keep the early preview on long turns, but don't decode every onset in rapid conversation.
INTERIM_INTERVAL_FRAMES = 250  # 8 s of audio, including pauses between turns.
#: Do not start an interim preview within ~0.77 s of the hard commit cap to avoid head-of-line blocking.
INTERIM_COMMIT_GUARD_FRAMES = 24
#: Skip best-effort interim previews when smoothed commit latency exceeds this budget (ms).
INTERIM_MAX_AVG_LATENCY_MS = 1200.0
#: Silence padding (~128 ms) appended when flushing a held-back hard-cut tail on immediate EOF.
HARD_CUT_EOF_PAD_FRAMES = 4
#: Audio read size from ffmpeg stdout (4 frames = 128 ms max per read; returns earlier if available).
STREAM_READ_BYTES = VAD_FRAME_BYTES * 4
#: Maximum queued commit segments awaiting Whisper inference before dropping the oldest.
STREAM_QUEUE_MAXSIZE = 4
#: Audio preserved across forced mid-speech cuts (1.0 s) so boundary words are heard whole.
FORCED_CUT_OVERLAP_BYTES = BYTES_PER_SECOND
#: Right-edge margin held back on forced mid-speech cuts to avoid emitting chopped half-words.
FORCED_CUT_EDGE_GUARD_SECONDS = 0.22
#: Small timestamp jitter cushion when skipping already-committed words in overlap audio.
OVERLAP_JITTER_SECONDS = 0.04
#: Minimum temporal overlap fraction (of the shorter unit) required to confirm a re-heard overlap
#: unit is the same acoustic pronunciation rather than a genuine repetition.
OVERLAP_SAME_UTTERANCE_MIN_RATIO = 0.25
#: Maximum midpoint drift (s) allowed between consecutive chunks' DTW timestamps for the same unit.
OVERLAP_SAME_UTTERANCE_MAX_MID_DRIFT_SECONDS = 0.20
#: Maximum start/end edge drift (s) allowed between consecutive chunks' timestamps for the same unit.
OVERLAP_SAME_UTTERANCE_MAX_EDGE_DRIFT_SECONDS = 0.25
#: Matching window (s) when a word timestamp has near-zero duration (< 20 ms).
OVERLAP_POINT_MATCH_TOLERANCE_SECONDS = 0.12


@dataclass(frozen=True)
class SpeechSegment:
    """One dynamically segmented speech span produced by ``AcousticSegmenter``."""

    audio: bytes
    is_natural_pause: bool
    is_clean_boundary: bool = True
    is_interim: bool = False


class SileroStreamVAD:
    """Per-stream stateful wrapper around faster-whisper's bundled Silero VAD v6 ONNX model."""

    def __init__(self) -> None:
        from faster_whisper.vad import get_vad_model

        self._session = get_vad_model().session
        self._h = np.zeros((1, 1, 128), dtype=np.float32)
        self._c = np.zeros((1, 1, 128), dtype=np.float32)
        self._context = np.zeros(VAD_CONTEXT_SAMPLES, dtype=np.float32)

    def __call__(self, pcm_frames: bytes) -> list[float]:
        """Return speech probability in [0, 1] for each 512-sample frame in ``pcm_frames``."""
        samples = np.frombuffer(pcm_frames, dtype=np.int16).astype(np.float32) / 32768.0
        n_frames = samples.size // VAD_FRAME_SAMPLES
        if n_frames == 0:
            return []
        frames = samples[: n_frames * VAD_FRAME_SAMPLES].reshape(n_frames, VAD_FRAME_SAMPLES)
        if n_frames == 1:
            ctxs = self._context.reshape(1, VAD_CONTEXT_SAMPLES)
        else:
            ctxs = np.vstack([self._context.reshape(1, VAD_CONTEXT_SAMPLES), frames[:-1, -VAD_CONTEXT_SAMPLES:]])
        inp = np.concatenate([ctxs, frames], axis=1)
        out, self._h, self._c = self._session.run(None, {"input": inp, "h": self._h, "c": self._c})
        self._context = frames[-1, -VAD_CONTEXT_SAMPLES:].copy()
        return [float(p) for p in out.reshape(-1)]


class AcousticSegmenter:
    """Dynamic VAD-driven audio segmenter for low-latency local Whisper streaming.

    Dispatches speech segments as soon as a natural acoustic pause is detected instead of waiting
    for a fixed 3-second buffer. During uninterrupted continuous speech, prefers splitting on a
    brief inter-word micro-pause after ``soft_max_speech_frames`` and enforces a hard ceiling at
    ``hard_max_speech_frames`` (signalling ``is_clean_boundary=False`` so the caller preserves
    audio overlap across the forced boundary).
    """

    def __init__(
        self,
        vad_fn: Callable[[bytes], list[float]] | None = None,
        *,
        speech_threshold: float = VAD_SPEECH_THRESHOLD,
        neg_threshold: float = VAD_NEG_THRESHOLD,
        pre_speech_pad_frames: int = PRE_SPEECH_PAD_FRAMES,
        min_speech_start_frames: int = MIN_SPEECH_START_FRAMES,
        min_speech_frames: int = MIN_SPEECH_FRAMES,
        silence_end_frames: int = SILENCE_END_FRAMES,
        micro_pause_frames: int = MICRO_PAUSE_FRAMES,
        soft_max_speech_frames: int = SOFT_MAX_SPEECH_FRAMES,
        hard_max_speech_frames: int = HARD_MAX_SPEECH_FRAMES,
        interim_first_frames: int = INTERIM_FIRST_FRAMES,
        interim_interval_frames: int = INTERIM_INTERVAL_FRAMES,
    ) -> None:
        self._vad_fn = vad_fn if vad_fn is not None else SileroStreamVAD()
        self.speech_threshold = speech_threshold
        self.neg_threshold = neg_threshold
        self.min_speech_start_frames = min_speech_start_frames
        self.min_speech_frames = min_speech_frames
        self.silence_end_frames = silence_end_frames
        self.micro_pause_frames = micro_pause_frames
        self.soft_max_speech_frames = soft_max_speech_frames
        self.hard_max_speech_frames = hard_max_speech_frames
        self.interim_first_frames = interim_first_frames
        self.interim_interval_frames = interim_interval_frames

        self._remainder = bytearray()
        self._pre_speech: deque[bytes] = deque(maxlen=pre_speech_pad_frames)
        self._onset_buf: list[bytes] = []
        self._speech_buf = bytearray()
        self._in_speech = False
        self._speech_frames = 0
        self._silence_frames = 0
        self._next_interim_frame = interim_first_frames
        self._preview_cooldown = 0
        # Kept strictly separate from current speech/onset detection so a brief noise click
        # (e.g. 64 ms) after a soft/hard cut never drops finalization of the prior utterance.
        self._has_unfinalized_utterance = False
        self._post_cut_silence_frames = 0
        self._has_pending_hard_cut_tail = False

    def push(self, pcm: bytes) -> list[SpeechSegment]:
        """Feed arbitrary 16 kHz s16le PCM bytes and return any completed speech segments."""
        if not pcm:
            return []
        self._remainder.extend(pcm)
        usable_bytes = (len(self._remainder) // VAD_FRAME_BYTES) * VAD_FRAME_BYTES
        if usable_bytes == 0:
            return []
        batch = bytes(self._remainder[:usable_bytes])
        del self._remainder[:usable_bytes]

        probs = self._vad_fn(batch)
        segments: list[SpeechSegment] = []
        for idx, prob in enumerate(probs):
            frame = batch[idx * VAD_FRAME_BYTES : (idx + 1) * VAD_FRAME_BYTES]
            seg = self._process_frame(frame, prob)
            if seg is not None:
                segments.append(seg)
        return segments

    def flush(self) -> list[SpeechSegment]:
        """Flush any buffered speech at end-of-stream so trailing words are not dropped."""
        segments: list[SpeechSegment] = []
        if self._in_speech:
            if self._remainder:
                even_len = (len(self._remainder) // 2) * 2
                if even_len:
                    self._speech_buf.extend(self._remainder[:even_len])
                self._remainder.clear()
            active_speech = self._speech_frames - self._silence_frames
            if self._has_pending_hard_cut_tail:
                # A hard cut just held back the right-edge word and EOF arrived immediately;
                # emit buffered tail or short silence so process_chunk decodes the overlap cleanly.
                audio = bytes(self._speech_buf) or (b"\x00" * (VAD_FRAME_BYTES * HARD_CUT_EOF_PAD_FRAMES))
                segments.append(SpeechSegment(audio=audio, is_natural_pause=True))
            elif self._speech_buf and (active_speech >= self.min_speech_frames or not self._has_unfinalized_utterance):
                segments.append(SpeechSegment(audio=bytes(self._speech_buf), is_natural_pause=True))
            elif self._has_unfinalized_utterance:
                # Brief noise onset (< min_speech_frames) right before EOF: skip transcribing the
                # noise burst while still finalizing the prior committed utterance for translation.
                segments.append(SpeechSegment(audio=b"", is_natural_pause=True))
            self._reset_speech()
            self._has_unfinalized_utterance = False
            self._post_cut_silence_frames = 0
            self._has_pending_hard_cut_tail = False
        elif self._has_pending_hard_cut_tail:
            segments.append(
                SpeechSegment(audio=b"\x00" * (VAD_FRAME_BYTES * HARD_CUT_EOF_PAD_FRAMES), is_natural_pause=True)
            )
            self._has_unfinalized_utterance = False
            self._post_cut_silence_frames = 0
            self._has_pending_hard_cut_tail = False
        elif self._has_unfinalized_utterance:
            segments.append(SpeechSegment(audio=b"", is_natural_pause=True))
            self._has_unfinalized_utterance = False
            self._post_cut_silence_frames = 0
        return segments

    def _reset_speech(self) -> None:
        self._speech_buf.clear()
        self._in_speech = False
        self._speech_frames = 0
        self._silence_frames = 0
        self._next_interim_frame = self.interim_first_frames

    def _process_frame(self, frame: bytes, prob: float) -> SpeechSegment | None:
        if self._preview_cooldown:
            self._preview_cooldown -= 1
        if not self._in_speech:
            if prob >= self.speech_threshold:
                self._onset_buf.append(frame)
                if len(self._onset_buf) >= self.min_speech_start_frames:
                    self._in_speech = True
                    self._speech_buf.clear()
                    for pad in self._pre_speech:
                        self._speech_buf.extend(pad)
                    for onset in self._onset_buf:
                        self._speech_buf.extend(onset)
                    self._pre_speech.clear()
                    self._speech_frames = len(self._onset_buf)
                    self._onset_buf.clear()
                    self._silence_frames = 0
                    self._next_interim_frame = self.interim_first_frames
                    # Do NOT clear _has_unfinalized_utterance on speech onset: if this onset
                    # turns out to be a brief noise burst (< min_speech_frames), the prior
                    # committed utterance must still finalize on subsequent silence or EOF.
                    self._post_cut_silence_frames = 0
                return None

            if self._onset_buf:
                for rejected in self._onset_buf:
                    self._pre_speech.append(rejected)
                self._onset_buf.clear()
            self._pre_speech.append(frame)

            if self._has_unfinalized_utterance and prob < self.neg_threshold:
                self._post_cut_silence_frames += 1
                if self._post_cut_silence_frames >= self.silence_end_frames:
                    self._has_unfinalized_utterance = False
                    self._post_cut_silence_frames = 0
                    return SpeechSegment(audio=b"", is_natural_pause=True)
            return None

        # Active speech state
        self._speech_buf.extend(frame)
        self._speech_frames += 1
        if prob >= self.speech_threshold:
            self._silence_frames = 0
        elif prob < self.neg_threshold:
            self._silence_frames += 1

        # 1. Natural pause detected -> finalize utterance immediately.
        if self._silence_frames >= self.silence_end_frames:
            active_speech = self._speech_frames - self._silence_frames
            needs_tail_flush = self._has_pending_hard_cut_tail
            needs_finalize = self._has_unfinalized_utterance
            audio = bytes(self._speech_buf)
            self._reset_speech()
            self._has_pending_hard_cut_tail = False
            self._pre_speech.clear()
            self._pre_speech.append(frame)
            if active_speech >= self.min_speech_frames or needs_tail_flush:
                self._has_unfinalized_utterance = False
                self._post_cut_silence_frames = 0
                return SpeechSegment(audio=audio, is_natural_pause=True, is_clean_boundary=True)
            if needs_finalize:
                self._has_unfinalized_utterance = False
                self._post_cut_silence_frames = 0
                return SpeechSegment(audio=b"", is_natural_pause=True, is_clean_boundary=True)
            return None

        # 2. Continuous speech past soft cap + inter-word micro-pause -> clean split.
        if self._speech_frames >= self.soft_max_speech_frames and self._silence_frames >= self.micro_pause_frames:
            audio = bytes(self._speech_buf)
            sil_so_far = self._silence_frames
            self._reset_speech()
            self._has_pending_hard_cut_tail = False
            self._pre_speech.clear()
            self._pre_speech.append(frame)
            self._has_unfinalized_utterance = True
            self._post_cut_silence_frames = sil_so_far
            return SpeechSegment(audio=audio, is_natural_pause=False, is_clean_boundary=True)

        # 3. Hard ceiling on continuous uninterrupted speech -> forced overlap cut.
        if self._speech_frames >= self.hard_max_speech_frames:
            audio = bytes(self._speech_buf)
            self._speech_buf.clear()
            self._speech_frames = 0
            self._silence_frames = 0
            self._next_interim_frame = self.interim_first_frames
            self._has_unfinalized_utterance = True
            self._post_cut_silence_frames = 0
            self._has_pending_hard_cut_tail = True
            return SpeechSegment(audio=audio, is_natural_pause=False, is_clean_boundary=False)

        # 4. Best-effort live interim preview on fresh utterance onset only while actively vocalizing
        # (zero trailing silence frames; avoids firing a preview right as a short phrase ends).
        if (
            self.interim_first_frames > 0
            and not self._has_unfinalized_utterance
            and self._speech_frames >= self._next_interim_frame
            and self._silence_frames == 0
            and self._speech_frames <= self.hard_max_speech_frames - INTERIM_COMMIT_GUARD_FRAMES
        ):
            self._next_interim_frame = self._speech_frames + self.interim_interval_frames
            # Skip this opportunity completely instead of starting late near a commit.
            if self._preview_cooldown:
                return None
            self._preview_cooldown = self.interim_interval_frames
            return SpeechSegment(
                audio=bytes(self._speech_buf),
                is_natural_pause=False,
                is_clean_boundary=False,
                is_interim=True,
            )

        return None


@dataclass
class ModelEntry:
    model: WhisperModel
    last_used: float


_loaded_models = {}
_active_booths_per_model = {}
_model_lock = threading.Lock()
_load_lock = threading.Lock()
_active_inferences = 0
_inference_counter_lock = threading.Lock()


def _run_counted_inference(decode: Callable[[], str], *, interim: bool) -> str:
    """Count live workers, independent of the lifetime of the awaiting coroutine."""
    global _active_inferences
    # A cancelled queued job never enters this function and never reserves capacity.
    with _inference_counter_lock:
        if interim and _active_inferences:
            return ""
        _active_inferences += 1
    try:
        return decode()
    finally:
        with _inference_counter_lock:
            _active_inferences -= 1


def _get_active_inferences() -> int:
    with _inference_counter_lock:
        return _active_inferences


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


# Matches single CJK/kana characters or contiguous Latin/digit words for overlap boundary alignment.
_ALIGNMENT_UNIT_RE = re.compile(
    r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]|[^\W_\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]+"
)


def _extract_alignment_units(text: str) -> list[tuple[str, int]]:
    """Return ``(normalized_unit, char_end)`` pairs from ``text`` for overlap suffix-prefix alignment."""
    norm = unicodedata.normalize("NFKC", text)
    return [(m.group(0).casefold(), m.end()) for m in _ALIGNMENT_UNIT_RE.finditer(norm)]


@dataclass(frozen=True)
class _TimedAlignmentUnit:
    """One normalized alignment unit with its acoustic ``[start, end]`` span in chunk coordinates."""

    unit: str
    start: float
    end: float


def _word_timed_units(word_text: str, w_start: float, w_end: float) -> list[tuple[_TimedAlignmentUnit, int]]:
    """Expand one Whisper word into per-unit ``(_TimedAlignmentUnit, char_end)`` pairs."""
    units = _extract_alignment_units(word_text)
    count = len(units)
    if count == 0:
        return []
    if count == 1:
        unit, char_end = units[0]
        return [(_TimedAlignmentUnit(unit=unit, start=w_start, end=w_end), char_end)]
    dur = max(0.0, w_end - w_start)
    step = dur / count
    return [
        (
            _TimedAlignmentUnit(unit=unit, start=w_start + idx * step, end=w_start + (idx + 1) * step),
            char_end,
        )
        for idx, (unit, char_end) in enumerate(units)
    ]


def _is_same_utterance_unit(
    prev_unit: _TimedAlignmentUnit,
    cand_unit: _TimedAlignmentUnit,
    overlap_audio_seconds: float,
) -> bool:
    """Return True iff ``cand_unit`` matches ``prev_unit`` acoustically in the overlap buffer."""
    if cand_unit.start >= overlap_audio_seconds:
        return False
    prev_mid = 0.5 * (prev_unit.start + prev_unit.end)
    cand_mid = 0.5 * (cand_unit.start + cand_unit.end)
    mid_diff = abs(cand_mid - prev_mid)
    prev_dur = max(0.0, prev_unit.end - prev_unit.start)
    cand_dur = max(0.0, cand_unit.end - cand_unit.start)
    if prev_dur < 0.02 or cand_dur < 0.02:
        return mid_diff <= OVERLAP_POINT_MATCH_TOLERANCE_SECONDS
    overlap = min(prev_unit.end, cand_unit.end) - max(prev_unit.start, cand_unit.start)
    min_dur = min(prev_dur, cand_dur)
    if overlap <= 0.0 or (overlap / min_dur) < OVERLAP_SAME_UTTERANCE_MIN_RATIO:
        return False
    return (
        mid_diff <= OVERLAP_SAME_UTTERANCE_MAX_MID_DRIFT_SECONDS
        and abs(cand_unit.start - prev_unit.start) <= OVERLAP_SAME_UTTERANCE_MAX_EDGE_DRIFT_SECONDS
        and abs(cand_unit.end - prev_unit.end) <= OVERLAP_SAME_UTTERANCE_MAX_EDGE_DRIFT_SECONDS
    )


def _deduplicate_overlap_words(
    emitted_tail_units: list[_TimedAlignmentUnit],
    words: list,
    overlap_audio_seconds: float,
) -> tuple[list[str], int]:
    """Strip ONLY leading overlap units confirmed to be duplicate re-recognitions of the same
    acoustic word emitted by the preceding forced cut (never truncating solely by timestamp).

    Returns ``(kept_word_texts, consumed_tail_units)`` so multi-segment Whisper outputs can
    continue matching remaining overlap units when an entire leading segment was stripped.
    """
    raw_texts = [w.word for w in words]
    if not emitted_tail_units or not words or overlap_audio_seconds <= 0.0:
        return raw_texts, 0

    cand_units: list[tuple[_TimedAlignmentUnit, int, int]] = []  # (timed_unit, word_idx, char_end_in_word)
    for w_idx, w in enumerate(words):
        w_end = float(w.end)
        raw_start = getattr(w, "start", None)
        w_start = float(raw_start) if raw_start is not None else w_end
        if w_start >= overlap_audio_seconds:
            break
        for timed_u, char_end in _word_timed_units(w.word, w_start, w_end):
            if timed_u.start >= overlap_audio_seconds:
                break
            cand_units.append((timed_u, w_idx, char_end))

    if not cand_units:
        return raw_texts, 0

    def _match_monotonic(start_c: int, start_p: int) -> tuple[int, int]:
        """Advance monotonically while each candidate unit matches an emitted overlap unit."""
        p_idx = start_p
        matched_end = start_c
        for c_idx in range(start_c, len(cand_units)):
            cand_u = cand_units[c_idx][0]
            match_j = None
            for j in range(p_idx, len(emitted_tail_units)):
                prev_u = emitted_tail_units[j]
                if prev_u.unit == cand_u.unit and _is_same_utterance_unit(prev_u, cand_u, overlap_audio_seconds):
                    match_j = j
                    break
            if match_j is None:
                break
            p_idx = match_j + 1
            matched_end = c_idx + 1
        return matched_end, p_idx

    matched_cand_end, consumed_tail = _match_monotonic(0, 0)

    # A later matching word alone cannot justify deleting an unmatched prefix ("not", "不").
    # Recover one clipped word at the left edge only with lexical and acoustic evidence
    # immediately before a verified anchor ("going to" -> "ing to").
    if matched_cand_end == 0 and len(cand_units) >= 2:
        first, anchor = cand_units[0][0], cand_units[1][0]
        for j in range(1, len(emitted_tail_units)):
            prior, match = emitted_tail_units[j - 1], emitted_tail_units[j]
            if (
                first.start < 0.25
                and first.end <= anchor.start + 0.05
                and max(first.start, prior.start) < min(first.end, prior.end)
                and first.unit != prior.unit
                and anchor.unit == match.unit
                and _is_same_utterance_unit(match, anchor, overlap_audio_seconds)
            ):
                end, consumed = _match_monotonic(1, j)
                suffix_len = max(3, len(prior.unit) // 2 + 1, (len(first.unit) + 1) // 2)
                # A shorter shared stem needs two following matches and tight timing.
                half = max(4, (len(prior.unit) + 1) // 2)
                clipped = len(first.unit) >= half and prior.unit.endswith(first.unit)
                extended = len(prior.unit) >= 5 and first.unit[:-1] == prior.unit
                if first.unit[-suffix_len:] == prior.unit[-suffix_len:] or (
                    end >= 3 and (clipped or extended) and _is_same_utterance_unit(prior, first, overlap_audio_seconds)
                ):
                    matched_cand_end, consumed_tail = end, consumed
                    break

    if matched_cand_end == 0:
        return raw_texts, 0

    _, last_w_idx, last_char_end = cand_units[matched_cand_end - 1]
    trimmed: list[str] = []
    remainder = unicodedata.normalize("NFKC", words[last_w_idx].word)[last_char_end:]
    # Drop bare punctuation left behind by a stripped overlap word (e.g. "," or ".").
    if remainder and any(unicodedata.category(ch)[0] not in ("P", "Z") for ch in remainder):
        trimmed.append(remainder)
    trimmed.extend(raw_texts[last_w_idx + 1 :])
    return trimmed, consumed_tail


def _strip_overlap_boundary_duplicates(
    emitted_tail_units: list[_TimedAlignmentUnit],
    words: list,
    overlap_audio_seconds: float,
) -> list[str]:
    """Strip ONLY leading overlap units whose text and acoustic timestamps confirm they are
    duplicate re-recognitions of words already emitted by the preceding forced cut.

    Short distinct words (e.g. ``"not"``, ``"to"``, ``"a"``) and genuine repetitions
    (e.g. ``"No, no"``, ``"Wait, wait"``, ``"好好"``, ``"注意，注意"``) are preserved even when
    their timestamps fall inside the overlap window.
    """
    trimmed, _ = _deduplicate_overlap_words(emitted_tail_units, words, overlap_audio_seconds)
    return trimmed


@dataclass
class _StreamOverlapState:
    """Tracks exact word-level overlap cutoffs and timed overlap tail units across forced splits."""

    skip_seconds: float = 0.0
    last_word_end: float | None = None
    overlap_audio_seconds: float = 0.0
    emitted_tail_units: list[_TimedAlignmentUnit] | None = None
    emitted_words: list[tuple[str, float, float]] | None = None

    def reset(self) -> None:
        self.skip_seconds = 0.0
        self.last_word_end = None
        self.overlap_audio_seconds = 0.0
        self.emitted_tail_units = None
        self.emitted_words = None


class LocalProvider(TranscriptionProvider):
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
        aggregator = CaptionAggregator(broadcast_callback, room_id=room_id, vocabulary=config.vocabulary)
        commit_queue: asyncio.Queue[SpeechSegment] = asyncio.Queue(maxsize=STREAM_QUEUE_MAXSIZE)
        # End of input must survive queue eviction and overload draining.
        reader_done = asyncio.Event()
        read_error: Exception | None = None
        work_available = asyncio.Event()
        pending_interim: SpeechSegment | None = None
        booth_state = BoothTranscriptionState(booth_id=booth_id)
        overlap_state = _StreamOverlapState()
        language = (language_code or "").lower().replace("_", "-").partition("-")[0]
        if language in {"zh", "en", "es"}:
            language_code = language
        if language in {"zh", "es"}:
            # Fewer forced cuts reduce re-decoding the same syllables with different
            # spellings, especially across Chinese script variants.
            segmenter = AcousticSegmenter(soft_max_speech_frames=112, hard_max_speech_frames=160, micro_pause_frames=8)
        elif language == "en":
            segmenter = AcousticSegmenter(soft_max_speech_frames=72, hard_max_speech_frames=96, micro_pause_frames=5)
        else:
            segmenter = AcousticSegmenter()
        dropped_since_last = False
        inference_busy = False
        preview_id: str | None = None

        def _allow_interim() -> bool:
            return (
                not inference_busy
                and commit_queue.empty()
                and _get_active_inferences() == 0
                and booth_state.inference_latency_avg_ms <= INTERIM_MAX_AVG_LATENCY_MS
            )

        async def dismiss_preview() -> None:
            # UI only. An interrupted handle_chunk/handle_clear may already have
            # allocated or published a final, so never retry it during teardown.
            nonlocal preview_id
            if preview_id is not None:
                await broadcast_callback(
                    booth_id, {"type": "caption", "status": "clear", "text": "", "preview_id": preview_id}
                )
                preview_id = None

        async def finish_turn() -> None:
            nonlocal preview_id
            booth_state.overlap_buffer = b""
            overlap_state.reset()
            state = aggregator.states.get(booth_id)
            if state and state.current_utterance:
                await aggregator.handle_clear(booth_id, broadcast_if_empty=False)
                preview_id = None
            else:
                await dismiss_preview()

        async def read_segments() -> None:
            nonlocal dropped_since_last, pending_interim, read_error
            while True:
                try:
                    raw = await process.stdout.read(STREAM_READ_BYTES)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # Raising here would cancel the consumer before it drains valid audio.
                    read_error = exc
                    break

                if not raw:
                    break

                for segment in segmenter.push(raw):
                    if segment.is_interim:
                        # Best-effort live preview kept outside commit_queue so it can never
                        # displace a commit. An already running preview still has to finish.
                        if _allow_interim():
                            pending_interim = segment
                            work_available.set()
                        continue

                    # Any commit immediately supersedes any unstarted preview.
                    pending_interim = None
                    if commit_queue.full():
                        try:
                            commit_queue.get_nowait()
                            booth_state.chunks_dropped_total += 1
                            booth_state.consecutive_drops += 1
                            dropped_since_last = True
                            logger.warning(
                                "[%s] Inference lagging: dropped oldest speech segment. Total dropped: %d",
                                booth_id,
                                booth_state.chunks_dropped_total,
                            )
                        except asyncio.QueueEmpty:
                            pass
                    try:
                        commit_queue.put_nowait(segment)
                        work_available.set()
                    except asyncio.QueueFull:
                        pass

            pending_interim = None
            for segment in segmenter.flush():
                await commit_queue.put(segment)
                work_available.set()

        async def audio_reader_task() -> None:
            nonlocal read_error, pending_interim
            try:
                await read_segments()
            except Exception as exc:
                # A failed push must not flush the broken VAD. A failed flush
                # must not replace an earlier stdout error or cancel valid work.
                if read_error is None:
                    read_error = exc
                else:
                    logger.exception("[%s] Secondary failure flushing audio", booth_id)
            finally:
                pending_interim = None
                reader_done.set()
                work_available.set()

        async def inference_task() -> None:
            nonlocal dropped_since_last, inference_busy, pending_interim, preview_id
            consecutive_errors = 0
            while True:
                # Strict commit-first scheduling: always drain commit_queue before touching pending_interim.
                if not commit_queue.empty():
                    segment = commit_queue.get_nowait()
                elif reader_done.is_set():
                    if read_error is not None:
                        # The missing pause may have been in the failed VAD batch.
                        # Leave preview-only cleanup to the bounded teardown below.
                        state = aggregator.states.get(booth_id)
                        if state and state.current_utterance:
                            await finish_turn()
                    break
                elif pending_interim is not None:
                    segment = pending_interim
                    pending_interim = None
                else:
                    work_available.clear()
                    if commit_queue.empty() and pending_interim is None:
                        await work_available.wait()
                    continue

                if segment.is_interim:
                    # Drop stale preview if a commit arrived or another booth just entered inference.
                    if not commit_queue.empty() or _get_active_inferences() > 0:
                        continue
                    inference_busy = True
                    try:
                        preview = await self.process_chunk(
                            segment.audio,
                            language_code,
                            model_variant,
                            config,
                            booth_state=booth_state,
                            interim=True,
                            pre_segmented=True,
                            overlap_state=overlap_state,
                        )
                    except (OSError, RuntimeError, ValueError) as exc:
                        logger.debug("[%s] Interim preview skipped after error: %s", booth_id, exc)
                    else:
                        if preview and commit_queue.empty() and not reader_done.is_set():
                            preview_id = preview_id or uuid.uuid4().hex
                            await aggregator.handle_interim(booth_id, preview, preview_id=preview_id)
                    finally:
                        inference_busy = False
                    continue

                if booth_state.consecutive_drops > 3:
                    logger.error("[%s] Overload Protection triggered. Pausing inference for 10s.", booth_id)
                    while not commit_queue.empty():
                        try:
                            commit_queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                    pending_interim = None
                    dropped_since_last = False
                    booth_state.consecutive_drops = 0
                    consecutive_errors = 0
                    await finish_turn()
                    await broadcast_callback(booth_id, "[Server overloaded - transcription temporarily paused]")
                    try:
                        await asyncio.wait_for(reader_done.wait(), timeout=10)
                    except TimeoutError:
                        pass
                    continue

                if dropped_since_last:
                    # A gap can include a lost pause. Never merge text across missing audio.
                    dropped_since_last = False
                    await finish_turn()

                if not segment.audio:
                    if segment.is_natural_pause:
                        await finish_turn()
                    continue

                booth_state.consecutive_drops = 0
                t0 = time.monotonic()
                inference_busy = True
                try:
                    trim_right = 0.0 if segment.is_clean_boundary else FORCED_CUT_EDGE_GUARD_SECONDS
                    overlap_len_before = len(booth_state.overlap_buffer)
                    overlap_state.overlap_audio_seconds = overlap_len_before / BYTES_PER_SECOND
                    text = await self.process_chunk(
                        segment.audio,
                        language_code,
                        model_variant,
                        config,
                        booth_state=booth_state,
                        pre_segmented=True,
                        trim_right_edge_seconds=trim_right,
                        overlap_state=overlap_state,
                    )
                except Exception as exc:
                    # A failed decode is an audio gap. Settle only text already accepted,
                    # including when this was the last pause before EOF.
                    await finish_turn()
                    if not isinstance(exc, (OSError, RuntimeError, ValueError)):
                        raise
                    consecutive_errors += 1
                    logger.error("[%s] Provider error (%d/3): %s", booth_id, consecutive_errors, exc)
                    if consecutive_errors >= 3:
                        await broadcast_callback(booth_id, "[Transcription provider failed. Check logs.]")
                        break
                else:
                    if segment.is_clean_boundary:
                        booth_state.overlap_buffer = b""
                        overlap_state.reset()
                    else:
                        if len(booth_state.overlap_buffer) > FORCED_CUT_OVERLAP_BYTES:
                            booth_state.overlap_buffer = booth_state.overlap_buffer[-FORCED_CUT_OVERLAP_BYTES:]
                        total_dur = (overlap_len_before + len(segment.audio)) / BYTES_PER_SECOND
                        new_overlap_dur = len(booth_state.overlap_buffer) / BYTES_PER_SECOND
                        overlap_start = total_dur - new_overlap_dur
                        overlap_state.overlap_audio_seconds = new_overlap_dur
                        if overlap_state.last_word_end is not None:
                            next_skip = (overlap_state.last_word_end - overlap_start) + OVERLAP_JITTER_SECONDS
                            overlap_state.skip_seconds = max(0.0, min(new_overlap_dur, next_skip))
                        else:
                            overlap_state.skip_seconds = 0.0
                        # Record ONLY timed units emitted inside the retained overlap audio region,
                        # shifted into the next chunk's coordinate frame so DTW drift can be verified
                        # as the same acoustic pronunciation without deleting genuine repetitions.
                        if overlap_state.emitted_words:
                            tail_units: list[_TimedAlignmentUnit] = []
                            for w_txt, w_start, w_end in overlap_state.emitted_words:
                                if w_end <= overlap_start:
                                    continue
                                for timed_u, _ in _word_timed_units(w_txt, w_start, w_end):
                                    if timed_u.end > overlap_start:
                                        tail_units.append(
                                            _TimedAlignmentUnit(
                                                unit=timed_u.unit,
                                                start=max(0.0, timed_u.start - overlap_start),
                                                end=max(0.0, timed_u.end - overlap_start),
                                            )
                                        )
                            overlap_state.emitted_tail_units = tail_units or None
                        else:
                            overlap_state.emitted_tail_units = None

                    consecutive_errors = 0

                    if text:
                        logger.debug("[%s] Transcribed: %s", booth_id, text)
                        await aggregator.handle_chunk(booth_id, text)
                        preview_id = None
                    elif preview_id is not None:
                        # Formal commit returned empty after an earlier preview was shown:
                        # restore settled partial text or clear the stale preview on screen.
                        state = aggregator.states.get(booth_id)
                        if state and state.current_utterance:
                            await aggregator.handle_partial(booth_id, state.current_utterance, finalize_on_limit=False)
                            preview_id = None
                        else:
                            await dismiss_preview()
                    if segment.is_natural_pause:
                        await aggregator.handle_clear(booth_id, broadcast_if_empty=False)
                finally:
                    inference_busy = False
                    latency = (time.monotonic() - t0) * 1000.0
                    if booth_state.inference_latency_avg_ms == 0:
                        booth_state.inference_latency_avg_ms = latency
                    else:
                        booth_state.inference_latency_avg_ms = (
                            0.8 * booth_state.inference_latency_avg_ms + 0.2 * latency
                        )
                    if latency > 3000.0:
                        logger.warning("[%s] Inference slow: %.0fms", booth_id, latency)

        reader = asyncio.create_task(audio_reader_task())
        inference = asyncio.create_task(inference_task())

        try:
            done, _ = await asyncio.wait([reader, inference], return_when=asyncio.FIRST_COMPLETED)
            if reader in done:
                await reader
            try:
                await inference
            except Exception as exc:
                if read_error is not None:
                    raise read_error from exc
                raise
            if read_error is not None:
                raise read_error
        finally:
            for task in (reader, inference):
                if not task.done():
                    task.cancel()
            await asyncio.gather(reader, inference, return_exceptions=True)
            if preview_id is not None:
                # A disconnected client must not block teardown or mask cancellation.
                try:
                    async with asyncio.timeout(1):
                        await dismiss_preview()
                except Exception:
                    logger.debug("[%s] Cannot clear stopped preview", booth_id, exc_info=True)

    async def process_chunk(
        self,
        chunk: bytes,
        language_code: str,
        model_variant: str,
        config: ProviderConfig,
        booth_state: BoothTranscriptionState | None = None,
        *,
        prompt: str | None = None,
        interim: bool = False,
        pre_segmented: bool = False,
        trim_right_edge_seconds: float = 0.0,
        overlap_state: _StreamOverlapState | None = None,
    ) -> str:
        """Transcribe one chunk. ``prompt`` is text Whisper reads as preceding speech, e.g.
        glossary terms so it spells them as written; None (the default) gives no prompt."""
        if booth_state:
            # Prepend the overlap (up to the last 1.0 s heard) to the current chunk, so a word cut
            # at the previous chunk's end is heard whole; words inside it are dropped below.
            overlap_seconds = (
                overlap_state.skip_seconds
                if overlap_state is not None
                else len(booth_state.overlap_buffer) / BYTES_PER_SECOND
            )
            overlap_audio = booth_state.overlap_buffer + chunk
            if not interim:
                # Keep the last 1.0 s of everything heard, not only of this chunk: a chunk shorter
                # than a second must not shorten the next overlap.
                booth_state.overlap_buffer = overlap_audio[-OVERLAP_BYTES:]
        else:
            overlap_seconds = 0.0
            overlap_audio = chunk

        audio_data = np.frombuffer(overlap_audio, np.int16).astype(np.float32) / 32768.0
        if prompt is None:
            prompt = config.prompt
        extra_kwargs = {}
        if interim:
            extra_kwargs["interim"] = True
        if pre_segmented:
            extra_kwargs["pre_segmented"] = True
        if trim_right_edge_seconds > 0.0:
            extra_kwargs["trim_right_edge_seconds"] = trim_right_edge_seconds
        if overlap_state is not None:
            extra_kwargs["overlap_state"] = overlap_state
        decode = functools.partial(
            self._run_inference,
            audio_data,
            language_code,
            model_variant,
            booth_state,
            prompt,
            overlap_seconds,
            terms=config.terms,
            **extra_kwargs,
        )
        return await asyncio.to_thread(_run_counted_inference, decode, interim=interim)

    def _run_inference(
        self,
        audio_data: np.ndarray,
        language_code: str,
        model_size: str,
        booth_state: BoothTranscriptionState | None,
        prompt: str | None = None,
        overlap_seconds: float = 1.0,
        terms: tuple[str, ...] = (),
        *,
        interim: bool = False,
        pre_segmented: bool = False,
        trim_right_edge_seconds: float = 0.0,
        overlap_state: _StreamOverlapState | None = None,
    ) -> str:
        model = get_model(model_size)
        # Word timestamps (cross-attention DTW) are only needed when filtering overlap or trimming
        # the right edge of a forced cut; skipping DTW on clean pre-segmented utterances saves ~23% CPU.
        has_overlap_audio = overlap_state is not None and overlap_state.overlap_audio_seconds > 0.0
        needs_word_timestamps = (not pre_segmented and not interim) or (
            overlap_seconds > 0.0 or has_overlap_audio or trim_right_edge_seconds > 0.0
        )
        options = {
            "beam_size": 1 if interim else 5,
            "vad_filter": not (interim or pre_segmented),
            "language": language_code if language_code else None,
            "word_timestamps": needs_word_timestamps,
            "compression_ratio_threshold": COMPRESSION_RATIO_THRESHOLD,
            "no_speech_threshold": NO_SPEECH_THRESHOLD,
            "log_prob_threshold": LOG_PROB_THRESHOLD,
            "condition_on_previous_text": False,
            "initial_prompt": prompt,
        }
        if interim:
            # Single greedy pass without temperature-fallback loops so an interim preview never
            # stalls a booth on a short fragment.
            options["best_of"] = 1
            options["temperature"] = 0.0
            if not needs_word_timestamps:
                options["without_timestamps"] = True
        elif pre_segmented:
            # Live streaming commits cap decoding at deterministic temperature=0.0 instead of
            # faster-whisper's default 6-temperature x best_of=5 fallback ladder, which can stall
            # a single short/uncertain chunk for 4-9+ seconds and cause cascading queue drops.
            options["temperature"] = 0.0
            options["best_of"] = 1
        segments = None
        hotwords = _hotwords(model_size, tuple(terms)) if terms and not interim else ""
        if hotwords:
            # Biases decoding towards the event glossary's spellings (#1164). Whisper can loop on the
            # hotwords instead (a long non-Latin glossary repeats "流媒体服务器1, ..."), and its
            # temperature fallback then retries the loop up to five more times, stalling the chunk
            # for 20 s or more. So the glossary gets one pass at temperature 0, and a chunk Whisper
            # rejects is transcribed again without it, as if the glossary were off.
            hw_options = {**options, "hotwords": hotwords, "temperature": 0.0}
            segments = list(model.transcribe(audio_data, **hw_options)[0])
            if any(_needs_fallback(segment) for segment in segments):
                logger.info("Whisper rejected the chunk with the glossary terms; transcribing it without them")
                segments = None
        if segments is None:
            # Without terms the call is unchanged (or bounded to temperature=0.0 when pre_segmented).
            raw_segments, _ = model.transcribe(audio_data, **options)
            segments = list(raw_segments)
            if (
                pre_segmented
                and not interim
                and any(getattr(seg, "compression_ratio", 0.0) > COMPRESSION_RATIO_THRESHOLD for seg in segments)
            ):
                # Allow at most ONE fast temperature=0.2 retry to break a genuine repetition loop
                # without ever triggering the unbounded 6-pass fallback avalanche.
                retry_options = {**options, "temperature": 0.2, "best_of": 1}
                segments = list(model.transcribe(audio_data, **retry_options)[0])

        audio_duration = len(audio_data) / 16000.0
        right_cutoff = audio_duration - trim_right_edge_seconds if trim_right_edge_seconds > 0.0 else None
        last_word_end: float | None = None
        emitted_words: list[tuple[str, float, float]] = []
        use_verified_overlap = overlap_state is not None and not interim and overlap_state.overlap_audio_seconds > 0.0
        remaining_tail_units: list[_TimedAlignmentUnit] = (
            list(overlap_state.emitted_tail_units) if use_verified_overlap and overlap_state.emitted_tail_units else []
        )

        valid_words = []
        for segment in segments:
            seg_nsp = getattr(segment, "no_speech_prob", 0.0)
            seg_lp = getattr(segment, "avg_logprob", 0.0)
            seg_cr = getattr(segment, "compression_ratio", 0.0)
            if pre_segmented and not interim:
                if (
                    seg_nsp > NO_SPEECH_THRESHOLD and seg_lp < LOG_PROB_THRESHOLD
                ) or seg_cr > COMPRESSION_RATIO_THRESHOLD:
                    continue
            kept = []
            consumed_tail = 0
            if not getattr(segment, "words", None):
                # Without word times there is no safe way to trim individual words.
                new_words = [segment.text]
            else:
                # A verified overlap must never discard a distinct word by time alone.
                kept = [
                    word
                    for word in segment.words
                    if (use_verified_overlap or word.end > overlap_seconds)
                    and (right_cutoff is None or word.end <= right_cutoff)
                ]
                if remaining_tail_units and kept:
                    new_words, consumed_tail = _deduplicate_overlap_words(
                        remaining_tail_units, kept, overlap_state.overlap_audio_seconds
                    )
                else:
                    new_words = [word.word for word in kept]

            # An echo must neither consume prior matches nor seed the next overlap.
            if prompt and _is_prompt_echo("".join(new_words), seg_nsp, prompt):
                continue
            if new_words:
                remaining_tail_units = []
            elif consumed_tail:
                remaining_tail_units = remaining_tail_units[consumed_tail:]
            if kept and new_words:
                # Dedupe removes a prefix and can shorten the first surviving token.
                for word, text in zip(kept[-len(new_words) :], new_words, strict=True):
                    last_word_end = float(word.end)
                    raw_start = getattr(word, "start", None)
                    start = float(raw_start) if raw_start is not None else last_word_end
                    emitted_words.append((text, start, last_word_end))
            valid_words.extend(new_words)

        if overlap_state is not None and not interim:
            overlap_state.last_word_end = last_word_end
            overlap_state.emitted_words = emitted_words

        return "".join(valid_words).strip()
