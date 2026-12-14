from __future__ import annotations

import asyncio
import gc
import importlib
import logging
import os
import threading
import time
from collections.abc import Awaitable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import ctranslate2
    from transformers import PreTrainedTokenizer, PreTrainedTokenizerFast

import pycountry
from huggingface_hub.utils import LocalEntryNotFoundError
from tqdm.auto import tqdm

from portal.config import settings
from portal.translations.constants import TranslationProviderEnum
from portal.translations.engine import (
    EngineKind,
    Language,
    TranslationContext,
    TranslationEngine,
    TranslationRows,
    translate_each,
)
from portal.translations.model_languages import fixed_language_model
from portal.translations.providers.base import TranslationProvider
from portal.translations.registry import LanguageTagging, get_translation_model
from portal.translations.vocabulary import protect_terms, restore_terms

logger = logging.getLogger(__name__)

_download_progress = {}
_progress_lock = threading.Lock()


def _ctranslate2():
    """Import ``ctranslate2`` lazily so importing this module does not initialize native ML libraries."""
    return importlib.import_module("ctranslate2")


def _huggingface_hub():
    return importlib.import_module("huggingface_hub")


def _transformers():
    return importlib.import_module("transformers")


class ModelDownloadTqdm(tqdm):
    def update(self, n=1):
        """Update download progress percentage for tqdm callbacks."""
        super().update(n)
        if hasattr(self, "total") and self.total is not None and self.total > 10 * 1024 * 1024:
            model_size = getattr(self, "_custom_model_id", "nllb-200-distilled-600M")
            with _progress_lock:
                if model_size not in _download_progress:
                    _download_progress[model_size] = {"n": 0, "total": 0, "rate": 0, "status": "downloading"}

                if self.total >= _download_progress[model_size].get("total", 0):
                    _download_progress[model_size]["n"] = self.n
                    _download_progress[model_size]["total"] = self.total
                    _download_progress[model_size]["rate"] = self.format_dict.get("rate", 0)
                    _download_progress[model_size]["status"] = "downloading"


def _hf_source(model_size: str) -> tuple[str, str]:
    """The Hugging Face repository and revision to load ``model_size`` from.

    A registered model comes from its pinned revision. Any other name is used as the
    repository itself, as before the registry.
    """
    entry = get_translation_model(model_size)
    if entry:
        return entry.hf_repo, entry.hf_revision
    return model_size, "main"


#: Names historically accepted for languages whose official or pycountry name differs.
_LEGACY_LANGUAGE_NAMES: Mapping[str, str] = MappingProxyType(
    {
        "Greek, Modern (1453-)": "el",
        "Greek": "el",
    }
)


def _engine_code(model_size: str, language_code: str, language_name: str) -> str | None:
    """The code ``model_size`` uses for a language, looked up by ISO 639-1 code.

    A model without a registry entry (an operator's own NLLB build, loaded from a path) uses
    the NLLB-200 language codes. A caller that has only the English name gets it resolved
    to its ISO code first; the name may also be the ISO code itself.
    """
    entry = fixed_language_model(TranslationProviderEnum.LOCAL.value, model_size)
    for code in (language_code, language_name):
        engine_code = entry.engine_code(code) if code else None
        if engine_code:
            return engine_code
    iso_code = _LEGACY_LANGUAGE_NAMES.get(language_name)
    if not iso_code and language_name:
        record = pycountry.languages.get(name=language_name)
        iso_code = getattr(record, "alpha_2", None)
    return entry.engine_code(iso_code) if iso_code else None


def trigger_download(model_size: str):
    """Trigger manual download of a translation model repository in the background."""
    logger.info(f"Triggering manual download for {model_size}")

    class ScopedTqdm(ModelDownloadTqdm):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._custom_model_id = model_size

    with _progress_lock:
        # Checked and set under the lock, so a second request for the same model starts no second download.
        if _download_progress.get(model_size, {}).get("status") == "downloading":
            return
        _download_progress[model_size] = {"n": 0, "total": 100, "rate": 0, "status": "downloading"}

    try:
        hf_repo_id, rev = _hf_source(model_size)

        _huggingface_hub().snapshot_download(repo_id=hf_repo_id, revision=rev, tqdm_class=ScopedTqdm)
        with _progress_lock:
            _download_progress[model_size]["status"] = "completed"
    except Exception as e:
        logger.error(f"Failed manual download: {e}")
        with _progress_lock:
            _download_progress[model_size]["status"] = "error"


def get_download_progress(model_size: str):
    """Return download/cache status; cache misses are normal, other probe failures warn."""
    with _progress_lock:
        prog = _download_progress.get(model_size)
        if prog:
            return dict(prog)

    # An operator's own build loaded from a folder is already on the server, as get_model_and_tokenizer treats it.
    if os.path.exists(model_size):
        return {"status": "completed", "n": 1, "total": 1, "rate": 0}

    # If not in active download, check if it exists on disk
    try:
        hf_repo_id, rev = _hf_source(model_size)

        _huggingface_hub().snapshot_download(repo_id=hf_repo_id, revision=rev, local_files_only=True)
        return {"status": "completed", "n": 1, "total": 1, "rate": 0}
    except LocalEntryNotFoundError:
        return {}
    except Exception as exc:
        logger.warning("Local model cache lookup failed (%s); download status unavailable", type(exc).__name__)
        return {}


@dataclass
class ModelEntry:
    model: ctranslate2.Translator
    tokenizer: PreTrainedTokenizer | PreTrainedTokenizerFast
    last_used: float
    device: str = "cpu"
    model_path: str = ""


#: Translations one loaded model runs at once. Each model's scheduler sends no more than this (#1188).
CT2_INTER_THREADS = 1

_loaded_models: dict[str, ModelEntry] = {}
_active_translations_per_model: dict[str, int] = {}
_in_flight_translators: dict[int, int] = {}
_retiring_memory_mb: dict[int, int] = {}
_refusal_logged: dict[str, float] = {}
_cpu_fallback_models: set[str] = set()
_cuda_unavailable = False
_thread_state = threading.local()
_model_lock = threading.Lock()
_load_lock = threading.Lock()
REFUSAL_LOG_SECS = 300.0

_PER_MODEL_CUDA_MARKERS = (
    "cublas_status_alloc_failed",
    "cudnn_status_alloc_failed",
    "out of memory",
)

_PROCESS_WIDE_CUDA_MARKERS = (
    "cublas",
    "cudnn",
    "cudart",
    "libcuda",
    "cuda driver",
    "driver version",
    "no cuda-capable device",
    "cuda initialization",
    "cudasetdevice",
)


def _is_process_wide_cuda_error(exc: Exception) -> bool:
    """Whether a CUDA failure indicates a broken process-wide CUDA runtime rather than a per-model limit."""
    msg = str(exc).lower()
    if any(marker in msg for marker in _PER_MODEL_CUDA_MARKERS) or "oom" in msg.split():
        return False
    return any(marker in msg for marker in _PROCESS_WIDE_CUDA_MARKERS)


def _record_cuda_failure(model_size: str, exc: Exception, *, process_wide: bool = False) -> None:
    """Fall back to CPU for ``model_size``, and disable CUDA process-wide on broken CUDA runtime/driver errors."""
    global _cuda_unavailable
    with _model_lock:
        _cpu_fallback_models.add(model_size)
        if process_wide or _is_process_wide_cuda_error(exc):
            _cuda_unavailable = True


def _track_in_flight(translator_id: int) -> None:
    with _model_lock:
        _in_flight_translators[translator_id] = _in_flight_translators.get(translator_id, 0) + 1


def _register_borrow_claim(translator: object) -> None:
    """Register a borrower's claim on ``translator`` while holding ``_model_lock``."""
    claims: list[int] | None = getattr(_thread_state, "borrowed_claims", None)
    if claims is not None:
        tid = id(translator)
        _in_flight_translators[tid] = _in_flight_translators.get(tid, 0) + 1
        claims.append(tid)


def _release_in_flight(translator_id: int) -> None:
    with _model_lock:
        remaining = _in_flight_translators.get(translator_id, 0) - 1
        if remaining <= 0:
            _in_flight_translators.pop(translator_id, None)
            _retiring_memory_mb.pop(translator_id, None)
        else:
            _in_flight_translators[translator_id] = remaining


def _current_thread_device() -> str:
    try:
        return _thread_state.device
    except AttributeError:
        return "cpu"


def increment_model_ref(model_size: str):
    with _model_lock:
        _active_translations_per_model[model_size] = _active_translations_per_model.get(model_size, 0) + 1


def decrement_model_ref(model_size: str):
    with _model_lock:
        if _active_translations_per_model.get(model_size, 0) <= 0:
            logger.warning(f"Reference count underflow for {model_size}! This indicates a bug in tracking.")
            _active_translations_per_model[model_size] = 0
        else:
            _active_translations_per_model[model_size] -= 1


def is_model_loaded(model_size: str) -> bool:
    """Whether ``model_size`` is in memory now (idle models are evicted after an hour)."""
    with _model_lock:
        return model_size in _loaded_models


def loaded_model_ids() -> list[str]:
    with _model_lock:
        return sorted(_loaded_models)


class ModelMemoryBudgetError(RuntimeError):
    """A local translation model cannot be loaded without exceeding the configured memory budget."""


def log_refused_load(model_size: str, error: ModelMemoryBudgetError) -> None:
    """Log a budget-refused load as an error once per ``REFUSAL_LOG_SECS`` per model; repeats go to debug."""
    now = time.monotonic()
    with _model_lock:
        last = _refusal_logged.get(model_size)
        first = last is None or now - last >= REFUSAL_LOG_SECS
        if first:
            _refusal_logged[model_size] = now
    if first:
        logger.error("[CT2] Cannot load model %s: %s (repeats are logged at debug)", model_size, error)
    else:
        logger.debug("[CT2] Cannot load model %s: %s", model_size, error)


def model_memory_mb(model_size: str) -> int:
    """Estimated memory a model takes from its registry entry, or 0 for an unregistered build."""
    entry = get_translation_model(model_size)
    return entry.approx_ram_mb if entry else 0


def ensure_model_fits_budget(model_size: str) -> tuple[int, int]:
    """Return ``(budget_mb, model_mb)`` or raise ``ModelMemoryBudgetError`` when ``model_size`` alone exceeds the cap."""
    budget = settings.local_translation_memory_mb
    needed = model_memory_mb(model_size)
    if budget > 0 and needed > budget:
        raise ModelMemoryBudgetError(
            f"{model_size} needs about {needed} MB, more than the {budget} MB per-process "
            "LOCAL_TRANSLATION_MEMORY_MB budget"
        )
    return budget, needed


def _plan_budget_evictions(
    model_size: str,
    *,
    evict: bool,
) -> list[tuple[str, str, PreTrainedTokenizer | PreTrainedTokenizerFast, float]]:
    """Check the per-process memory budget for ``model_size`` and optionally evict idle LRU models.

    Returns ``(name, model_path, tokenizer, last_used)`` metadata (without the C++ translator
    instance) for each evicted model so callers can garbage-collect the weights before allocating
    the new translator and restore evicted models if construction of the new translator fails.
    """
    budget, needed = ensure_model_fits_budget(model_size)
    if budget <= 0 or needed <= 0:
        return []

    with _model_lock:
        if model_size in _loaded_models:
            return []
        used = sum(model_memory_mb(loaded) for loaded in _loaded_models) + sum(_retiring_memory_mb.values())
        idle_oldest_first = sorted(
            (
                name
                for name in _loaded_models
                if _active_translations_per_model.get(name, 0) == 0 and model_memory_mb(name) > 0
            ),
            key=lambda name: _loaded_models[name].last_used,
        )
        to_evict: list[str] = []
        for name in idle_oldest_first:
            if used + needed <= budget:
                break
            used -= model_memory_mb(name)
            to_evict.append(name)
        if used + needed > budget:
            raise ModelMemoryBudgetError(
                f"Not enough memory to load {model_size} (about {needed} MB): models in use take about "
                f"{used} MB of the {budget} MB per-process LOCAL_TRANSLATION_MEMORY_MB budget"
            )
        if not evict:
            return []
        evicted: list[tuple[str, str, PreTrainedTokenizer | PreTrainedTokenizerFast, float]] = []
        for name in to_evict:
            logger.info("Evicting idle translation model %s to make room for %s", name, model_size)
            removed = _loaded_models.pop(name)
            evicted.append((name, removed.model_path, removed.tokenizer, removed.last_used))
            del removed
    if evicted:
        gc.collect()
    return evicted


def make_room_for(model_size: str, *, evict: bool = True) -> None:
    """Evict least-recently-used idle models in this process until ``model_size`` fits the budget, or refuse.

    With ``evict=False``, only checks whether ``model_size`` can fit in this worker process's
    ``LOCAL_TRANSLATION_MEMORY_MB`` budget without evicting anything yet.

    Models currently translating (active references > 0) are never evicted, and nothing is evicted
    when freeing every idle model would still not fit ``model_size``. Must not be called while
    holding ``_model_lock``.
    """
    _plan_budget_evictions(model_size, evict=evict)


def _restore_evicted(
    evicted: Sequence[tuple[str, str, PreTrainedTokenizer | PreTrainedTokenizerFast, float]],
) -> None:
    """Reload idle models that were evicted for a load whose translator failed to construct."""
    for name, saved_path, saved_tokenizer, saved_last_used in evicted:
        with _model_lock:
            if name in _loaded_models:
                continue
        try:
            path = saved_path or _resolve_local_model_path(name)
            make_room_for(name, evict=False)
            restored_model, restored_device = _create_translator(name, path)
        except (RuntimeError, ValueError, OSError, MemoryError) as exc:
            logger.warning("Could not restore evicted translation model %s after failed load: %s", name, exc)
            continue
        with _model_lock:
            if name not in _loaded_models:
                _loaded_models[name] = ModelEntry(
                    model=restored_model,
                    tokenizer=saved_tokenizer,
                    last_used=saved_last_used,
                    device=restored_device,
                    model_path=path,
                )


def _resolve_local_model_path(model_size: str) -> str:
    if os.path.exists(model_size):
        return model_size
    # Only an Admin downloads a model (#1191), so a room translating never fetches one.
    hf_repo_id, rev = _hf_source(model_size)
    return _huggingface_hub().snapshot_download(repo_id=hf_repo_id, revision=rev, local_files_only=True)


def _create_translator(
    model_size: str,
    local_model_path: str,
    *,
    force_cpu: bool = False,
) -> tuple[ctranslate2.Translator, str]:
    ct2 = _ctranslate2()
    cpu_count = os.cpu_count() or 4
    intra_threads = min(cpu_count, 2)
    with _model_lock:
        prefer_cpu = force_cpu or _cuda_unavailable or model_size in _cpu_fallback_models
    use_cuda = False
    if not prefer_cpu:
        try:
            use_cuda = ct2.get_cuda_device_count() > 0
        except (RuntimeError, OSError) as exc:
            _record_cuda_failure(model_size, exc, process_wide=True)
            logger.warning("CUDA device check failed for %s, falling back to CPU: %s", model_size, exc)
    devices: tuple[str, ...] = ("cuda", "cpu") if use_cuda else ("cpu",)
    for device in devices:
        if device == "cuda":
            with _model_lock:
                if _cuda_unavailable or model_size in _cpu_fallback_models:
                    continue
        try:
            translator = ct2.Translator(
                local_model_path,
                device=device,
                # Keep int8 on CPU as before; on CUDA let CTranslate2 choose the fastest type the GPU supports.
                compute_type="int8" if device == "cpu" else "auto",
                inter_threads=CT2_INTER_THREADS,
                intra_threads=intra_threads,
            )
            logger.info("Loaded translation model %s on %s", model_size, device)
            return translator, device
        except (RuntimeError, ValueError, OSError, MemoryError) as exc:
            if device == "cpu":
                raise
            _record_cuda_failure(model_size, exc)
            logger.warning(
                "Could not load translation model %s on CUDA, falling back to CPU: %s",
                model_size,
                exc,
            )
    raise RuntimeError(f"No inference device available for {model_size}")


def get_model_and_tokenizer(model_size: str):
    """Load or retrieve the cached CTranslate2 generator and tokenizer for a local model."""
    with _model_lock:
        if model_size in _loaded_models:
            entry = _loaded_models[model_size]
            entry.last_used = time.monotonic()
            _thread_state.device = entry.device
            _register_borrow_claim(entry.model)
            return entry.model, entry.tokenizer

    with _load_lock:
        # Double-check inside the load lock
        with _model_lock:
            if model_size in _loaded_models:
                entry = _loaded_models[model_size]
                entry.last_used = time.monotonic()
                _thread_state.device = entry.device
                _register_borrow_claim(entry.model)
                return entry.model, entry.tokenizer

        # Refuse early when the model cannot fit, without evicting idle models before files/tokenizer load.
        make_room_for(model_size, evict=False)

        logger.info("Loading translation model: %s", model_size)
        local_model_path = _resolve_local_model_path(model_size)

        reg_entry = get_translation_model(model_size)
        if reg_entry and reg_entry.tokenizer_type:
            tokenizer_options = {"tokenizer_type": reg_entry.tokenizer_type}
        else:
            tokenizer_options = {"src_lang": "eng_Latn"}
        tokenizer = _transformers().AutoTokenizer.from_pretrained(  # nosec
            local_model_path, revision="main", **tokenizer_options
        )

        # Evict idle LRU models before allocating the translator so peak memory stays within budget,
        # and restore them if constructing the new translator fails on every available device.
        evicted = _plan_budget_evictions(model_size, evict=True)
        loaded = False
        try:
            model, device = _create_translator(model_size, local_model_path)
            with _model_lock:
                _loaded_models[model_size] = ModelEntry(
                    model=model,
                    tokenizer=tokenizer,
                    last_used=time.monotonic(),
                    device=device,
                    model_path=local_model_path,
                )
                _refusal_logged.pop(model_size, None)
                _thread_state.device = device
                _register_borrow_claim(model)
                loaded = True
                return _loaded_models[model_size].model, _loaded_models[model_size].tokenizer
        finally:
            if not loaded and evicted:
                _restore_evicted(evicted)


@contextmanager
def _borrow_translator(model_size: str):
    """Acquire ``model_size`` and track its translator reference until the caller exits."""
    prev_claims = getattr(_thread_state, "borrowed_claims", None)
    claims: list[int] = []
    _thread_state.borrowed_claims = claims
    _thread_state.device = "cpu"
    holder: list[Any] = []
    try:
        model, tokenizer = get_model_and_tokenizer(model_size)
        model_device = _current_thread_device()
        holder.append(model)
        if not claims:
            # Monkeypatched get_model_and_tokenizer in unit tests skips internal claim registration.
            claim_id = id(model)
            _track_in_flight(claim_id)
            claims.append(claim_id)
        del model
        yield holder, tokenizer, model_device
    finally:
        _thread_state.borrowed_claims = prev_claims
        holder.clear()
        for claim_id in claims:
            _release_in_flight(claim_id)


def _reload_on_cpu(model_size: str, cause: Exception | None = None) -> ctranslate2.Translator:
    """Release a failed CUDA model first, then load its CPU replacement within the memory budget."""
    if cause is not None:
        _record_cuda_failure(model_size, cause)
    with _load_lock:
        with _model_lock:
            entry = _loaded_models.get(model_size)
            if entry is not None and entry.device == "cpu":
                entry.last_used = time.monotonic()
                return entry.model
            _cpu_fallback_models.add(model_size)
            local_model_path = entry.model_path if entry and entry.model_path else ""
            tokenizer = entry.tokenizer if entry else None
            # Remove the failed CUDA entry before constructing the CPU translator so both instances
            # do not occupy memory simultaneously and budget checks count the replacement.
            if entry is not None:
                old_id = id(entry.model)
                needed = model_memory_mb(model_size)
                if needed > 0 and _in_flight_translators.get(old_id, 0) > 0:
                    _retiring_memory_mb[old_id] = needed
            _loaded_models.pop(model_size, None)
            del entry

        gc.collect()

        if not local_model_path:
            local_model_path = _resolve_local_model_path(model_size)
        if tokenizer is None:
            reg_entry = get_translation_model(model_size)
            tokenizer_options = (
                {"tokenizer_type": reg_entry.tokenizer_type}
                if reg_entry and reg_entry.tokenizer_type
                else {"src_lang": "eng_Latn"}
            )
            tokenizer = _transformers().AutoTokenizer.from_pretrained(  # nosec
                local_model_path, revision="main", **tokenizer_options
            )

        evicted = _plan_budget_evictions(model_size, evict=True)
        loaded = False
        try:
            cpu_model, _ = _create_translator(model_size, local_model_path, force_cpu=True)
            with _model_lock:
                _loaded_models[model_size] = ModelEntry(
                    model=cpu_model,
                    tokenizer=tokenizer,
                    last_used=time.monotonic(),
                    device="cpu",
                    model_path=local_model_path,
                )
                _refusal_logged.pop(model_size, None)
                loaded = True
                return cpu_model
        finally:
            if not loaded and evicted:
                _restore_evicted(evicted)


def _translate_ct2(
    model_size: str,
    holder: list[ctranslate2.Translator],
    model_device: str,
    sources: Sequence[Sequence[str]],
    **options,
):
    """Run ``translate_batch``, falling back to CPU once if a CUDA translator fails at runtime."""
    claims: list[int] | None = getattr(_thread_state, "borrowed_claims", None)
    cuda_id = id(holder[0])
    local_tracked_id: int | None = None
    if claims is None:
        _track_in_flight(cuda_id)
        local_tracked_id = cuda_id
    try:
        return holder[0].translate_batch(sources, **options)
    except RuntimeError as exc:
        with _model_lock:
            entry = _loaded_models.get(model_size)
            # True when this call ran on CUDA, even if a concurrent call already swapped the cache to CPU.
            was_cuda = model_device == "cuda" or (
                entry is not None and entry.model is holder[0] and entry.device == "cuda"
            )
            del entry
        if not was_cuda:
            raise
        # Detach the traceback so any log handler retaining `exc` in LogRecord.args cannot keep
        # translate_batch's `self` (the failed CUDA translator) alive in memory.
        exc.__traceback__ = None
        failure = exc
        logger.warning(
            "CUDA inference failed for translation model %s, reloading on CPU: %s",
            model_size,
            exc,
        )
        # Drop our in-flight claim and reference before reloading so the failed CUDA translator is
        # freed before its CPU replacement is allocated unless another borrower still holds it.
        if claims is not None and cuda_id in claims:
            claims.remove(cuda_id)
            _release_in_flight(cuda_id)
        elif local_tracked_id is not None:
            _release_in_flight(local_tracked_id)
            local_tracked_id = None
        holder.clear()
    finally:
        if local_tracked_id is not None:
            _release_in_flight(local_tracked_id)

    cpu_model = _reload_on_cpu(model_size, failure)
    holder.append(cpu_model)
    if claims is not None:
        cpu_id = id(cpu_model)
        _track_in_flight(cpu_id)
        claims.append(cpu_id)
    del cpu_model
    _thread_state.device = "cpu"
    return holder[0].translate_batch(sources, **options)


def evict_idle_models(now: float | None = None) -> list[str]:
    """Evict loaded models that have been idle for over an hour and have zero active references."""
    current = time.monotonic() if now is None else now
    to_delete: list[str] = []
    with _model_lock:
        for size, entry in _loaded_models.items():
            refs = _active_translations_per_model.get(size, 0)
            if refs == 0 and (current - entry.last_used) > 3600:  # 1 hour idle
                to_delete.append(size)
        for size in to_delete:
            logger.info("Evicting idle translation model: %s", size)
            del _loaded_models[size]
    if to_delete:
        gc.collect()
    return to_delete


async def eviction_loop():
    while True:
        await asyncio.sleep(60 * 15)  # Check every 15 minutes
        evict_idle_models()


_eviction_task = None


def start_eviction_loop():
    global _eviction_task
    if _eviction_task is None:
        try:
            loop = asyncio.get_running_loop()
            _eviction_task = loop.create_task(eviction_loop())
        except RuntimeError:
            pass


async def _in_thread(func, /, *args):
    """Run blocking inference in a thread and return its result.

    A thread cannot be stopped, so when the caller is cancelled (say by a timeout) this waits
    for the thread to finish before passing the cancellation on. The call then ends only when
    the model is free again, which keeps the scheduler's slot taken until then (#1188).
    """
    work = asyncio.ensure_future(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        # A second cancel while waiting here (shutdown, or a caller cancelling again) interrupts
        # the wait: the call then ends, and its slot is freed, while the thread still runs. That
        # is acceptable at shutdown, the only place it is expected.
        await asyncio.wait([work])
        raise


def _translate_with_target_tag(
    model_or_holder: ctranslate2.Translator | list[ctranslate2.Translator],
    tokenizer,
    text: str,
    target_tag: str,
    model_size: str = "",
    model_device: str = "cpu",
) -> str:
    """Translate with a model that reads a ``<2xx>`` target tag in front of the text (MADLAD-400).

    The model detects the source language itself, so only the target is named.
    """
    holder = model_or_holder if isinstance(model_or_holder, list) else [model_or_holder]
    del model_or_holder
    source = tokenizer.convert_ids_to_tokens(tokenizer.encode(f"{target_tag} {text}"))
    results = _translate_ct2(model_size, holder, model_device, [source], beam_size=1, max_decoding_length=256)
    if not results or not results[0].hypotheses:
        return ""
    target = tokenizer.convert_tokens_to_ids(results[0].hypotheses[0])
    return tokenizer.decode(target, skip_special_tokens=True).strip()


class LocalProvider(TranslationProvider, TranslationEngine):
    """NLLB and M2M100 through CTranslate2, in the portal process."""

    kind = EngineKind.CT2_SEQ2SEQ
    #: Each loaded model runs ``CT2_INTER_THREADS`` translations at a time. Several models can be
    #: loaded at once, so the worker gives each model its own scheduler with this limit.
    max_concurrency = CT2_INTER_THREADS

    #: Set once the operator has been told the interpretation settings do not apply here.
    _warned_unsupported_settings = False

    def __init__(self):
        start_eviction_loop()

    async def translate_batch(
        self,
        source: Language,
        targets: Sequence[Language],
        texts: Sequence[str],
        context: TranslationContext,
        *,
        model: str,
        api_key: str | None = None,
    ) -> TranslationRows:
        """Translate the text/target grid in one CT2 batch, preserving row and column order.

        Glossary placeholders are target-specific. Only cells that lose a placeholder are
        retried, together in a second batch, before anything reaches a listener.
        """
        entry = get_translation_model(model)
        if entry is None or not entry.supports_multi_target_batch or len(texts) * len(targets) <= 1:
            return await self._translate_each(source, targets, texts, context, model=model, api_key=api_key)
        rows: TranslationRows = [[None for _ in targets] for _ in texts]
        if not texts or not targets:
            return rows
        if not settings.local_translation_allows(model) and model != settings.live_demo_translation_model:
            logger.error("[CT2] Model %r is not offered on this server", model)
            return rows
        self._warn_prompt_settings(context.persona, context.style)
        source_token = _engine_code(model, source.code, source.name)
        if not source_token and entry.language_tagging is not LanguageTagging.TARGET_TAG:
            return rows
        cells = []
        for row, text in enumerate(texts):
            for col, target in enumerate(targets):
                target_token = _engine_code(model, target.code, target.name)
                if target_token:
                    protected = protect_terms(text, context.vocabulary_for(target))
                    cells.append((row, col, target_token, protected))
        if not cells:
            return rows
        values = await _in_thread(
            self._run_batch_inference,
            [(segment.text, token) for _, _, token, segment in cells],
            source_token or "",
            model,
        )
        retry = []
        for (row, col, token, protected), translated in zip(cells, values, strict=True):
            if translated is not None and protected.target_terms:
                restored = restore_terms(translated, protected)
                if restored is None:
                    retry.append((row, col, token))
                    continue
                translated = restored
            rows[row][col] = translated
        if retry:
            values = await _in_thread(
                self._run_batch_inference,
                [(texts[row], token) for row, _, token in retry],
                source_token or "",
                model,
            )
            for (row, col, _), translated in zip(retry, values, strict=True):
                rows[row][col] = translated
        return rows

    async def _translate_each(
        self,
        source: Language,
        targets: Sequence[Language],
        texts: Sequence[str],
        context: TranslationContext,
        *,
        model: str,
        api_key: str | None,
    ) -> TranslationRows:
        def translate_one(text: str, target: Language) -> Awaitable[str | None]:
            """Translate one text into one target language using the local engine."""
            return self.translate(
                provider_name=TranslationProviderEnum.LOCAL.value,
                text=text,
                target_lang_name=target.name,
                target_lang_code=target.code,
                source_lang_name=source.name,
                source_lang_code=source.code,
                model=model,
                api_key=api_key,
                persona=context.persona,
                style=context.style,
                vocabulary_entries=context.vocabulary_for(target),
            )

        return await translate_each(translate_one, targets, texts)

    def _run_batch_inference(
        self, cells: Sequence[tuple[str, str]], source_token: str, model_size: str
    ) -> list[str | None]:
        values: list[str | None] = ["" for _ in cells]
        active = [(i, text.strip(), token) for i, (text, token) in enumerate(cells) if text.strip()]
        if not active:
            return values
        increment_model_ref(model_size)
        try:
            with _borrow_translator(model_size) as (holder, tokenizer, model_device):
                entry = get_translation_model(model_size)
                target_tags = entry is not None and entry.language_tagging is LanguageTagging.TARGET_TAG
                sources = []
                indices = []
                prefixes = []
                for index, text, token in active:
                    encoded = tokenizer.convert_ids_to_tokens(tokenizer.encode(f"{token} {text}" if target_tags else text))
                    if not encoded:
                        continue
                    if not target_tags:
                        encoded[0] = source_token
                        prefixes.append([token])
                    sources.append(encoded)
                    indices.append((index, token))
                if not sources:
                    return values
                options = {} if target_tags else {"target_prefix": prefixes}
                results = _translate_ct2(
                    model_size, holder, model_device, sources, beam_size=1, max_decoding_length=256, **options
                )
                for (index, token), result in zip(indices, results, strict=True):
                    if not result.hypotheses:
                        continue
                    tokens = result.hypotheses[0]
                    if not target_tags and tokens and tokens[0] == token:
                        tokens = tokens[1:]
                    ids = tokenizer.convert_tokens_to_ids(tokens)
                    # Match each model's existing single-target decoder (MADLAD strips
                    # special tokens; NLLB retains them after removing its language prefix).
                    values[index] = tokenizer.decode(ids, skip_special_tokens=target_tags).strip()
                return values
        except LocalEntryNotFoundError:
            logger.error(
                "[CT2] Model %r is not downloaded. An Admin must download it on the Translation models page.",
                model_size,
            )
            for index, _, _ in active:
                values[index] = None
            return values
        except ModelMemoryBudgetError as exc:
            log_refused_load(model_size, exc)
            for index, _, _ in active:
                values[index] = None
            return values
        except (RuntimeError, ValueError, OSError, MemoryError) as exc:
            # Model/native failures fail the call without disclosing transcript or glossary text.
            logger.warning("[CT2] Batch inference failed for model %s (%s)", model_size, type(exc).__name__)
            for index, _, _ in active:
                values[index] = None
            return values
        finally:
            decrement_model_ref(model_size)

    def _warn_prompt_settings(self, persona: str | None, style: str | None) -> None:
        ignored = [name for name, value in (("persona", persona), ("style", style)) if value]
        if ignored and not LocalProvider._warned_unsupported_settings:
            LocalProvider._warned_unsupported_settings = True
            logger.warning(
                "[NLLB] The local provider ignores %s: NLLB takes no system prompt. "
                "Select a cloud translation provider for these settings to take effect.",
                ", ".join(ignored),
            )

    async def translate(
        self,
        provider_name: str,
        text: str,
        target_lang_name: str,
        target_lang_code: str,
        source_lang_name: str,
        model: str,
        api_key: str | None,
        persona: str | None = None,
        style: str | None = None,
        vocabulary_entries: Sequence[Any] = (),
        source_lang_code: str = "",
    ) -> str | None:
        """Translate a single text using a local sequence-to-sequence model."""
        logger.debug(
            f"[NLLB] translate called: source='{source_lang_name}' -> target='{target_lang_name}' "
            f"model='{model}' text_len={len(text)}"
        )
        # A room left on a model the operator no longer offers stops here. The live demo's model
        # is the operator's own setting, so it works even when rooms are not offered it.
        if not settings.local_translation_allows(model) and model != settings.live_demo_translation_model:
            logger.error("[NLLB] Model %r is not offered on this server (LOCAL_TRANSLATION_MODELS)", model)
            return None
        # NLLB is sequence-to-sequence and has no system-prompt channel, so persona and style
        # cannot be applied here (glossary terms are, through placeholders). Say so once per
        # process rather than letting configured settings look active.
        self._warn_prompt_settings(persona, style)

        target_lang_token = _engine_code(model, target_lang_code, target_lang_name)
        source_lang_token = _engine_code(model, source_lang_code, source_lang_name)
        entry = get_translation_model(model)
        # A target-tag model (MADLAD-400) detects the spoken language itself and is told only the
        # target, so a source language it has no tag for, or none at all, does not stop it.
        needs_source = entry is None or entry.language_tagging is not LanguageTagging.TARGET_TAG
        if not target_lang_token:
            logger.error("[NLLB] Model %r does not translate into %r (%s)", model, target_lang_code, target_lang_name)
            return None
        if not source_lang_token and needs_source:
            logger.error("[NLLB] Model %r does not translate from %r (%s)", model, source_lang_code, source_lang_name)
            return None
        source_lang_token = source_lang_token or ""

        logger.debug(
            f"[NLLB] Language tokens resolved: source_token='{source_lang_token}' target_token='{target_lang_token}'"
        )
        segment = protect_terms(text, vocabulary_entries)
        if segment.target_terms:
            translated = await _in_thread(
                self._run_inference, segment.text, source_lang_token, target_lang_token, model
            )
            if translated is None:
                return None
            restored = restore_terms(translated, segment)
            if restored is not None:
                return restored
            # Never show a placeholder to listeners: translate the original segment instead.
            logger.debug("[NLLB] Glossary placeholders did not survive translation; using the plain translation")
        return await _in_thread(self._run_inference, text, source_lang_token, target_lang_token, model)

    def _run_inference(self, text: str, source_lang_token: str, target_lang_token: str, model_size: str) -> str | None:
        if not text or not text.strip():
            return ""
        increment_model_ref(model_size)
        try:
            with _borrow_translator(model_size) as (holder, tokenizer, model_device):
                entry = get_translation_model(model_size)
                if entry is not None and entry.language_tagging is LanguageTagging.TARGET_TAG:
                    return _translate_with_target_tag(
                        holder, tokenizer, text.strip(), target_lang_token, model_size, model_device
                    )

                source = tokenizer.convert_ids_to_tokens(tokenizer.encode(text.strip()))
                if not source:
                    return ""

                # The tokenizer puts English (eng_Latn for NLLB, __en__ for M2M100) as the first token.
                # We must replace it with the actual source language token for the model to translate correctly.
                source[0] = source_lang_token
                # beam_size=1 provides 3x-4x speedup with high accuracy for real-time text
                results = _translate_ct2(
                    model_size,
                    holder,
                    model_device,
                    [source],
                    target_prefix=[[target_lang_token]],
                    beam_size=1,
                    max_decoding_length=256,
                )
                if not results or not results[0].hypotheses:
                    return ""
                target = results[0].hypotheses[0]
                # Strip target language prefix token if present
                if target and target[0] == target_lang_token:
                    target = target[1:]
                translated_text = tokenizer.decode(tokenizer.convert_tokens_to_ids(target))
                return translated_text.strip()

        except LocalEntryNotFoundError:
            logger.error(
                "[NLLB] Model %r is not downloaded. An Admin must download it on the Translation models page.",
                model_size,
            )
            return None
        except ModelMemoryBudgetError as exc:
            log_refused_load(model_size, exc)
            return None
        except Exception as e:
            import traceback

            logger.error(
                f"[NLLB] _run_inference failed: {e}\n"
                f"source_token={source_lang_token}, target_token={target_lang_token}, model={model_size}\n"
                f"{traceback.format_exc()}"
            )
            return None
        finally:
            decrement_model_ref(model_size)
